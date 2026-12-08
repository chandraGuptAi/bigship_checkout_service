"""Shared fixtures.

Unit tests need no external services. Integration tests (``-m integration``) need the local Compose PostgreSQL and
Redis. They use a dedicated ``bsc_test`` database and never touch the development database.
"""

from __future__ import annotations

import base64
import json
import os
import secrets
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

from app.core.config import Settings
from app.core.dependencies import Container
from app.main import create_app

ROOT = Path(__file__).resolve().parents[1]


def b64key() -> str:
    return base64.b64encode(secrets.token_bytes(32)).decode()


def _dotenv() -> dict[str, str]:
    path = ROOT / ".env"
    out: dict[str, str] = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                out[k.strip()] = v.strip()
    return out


def service_urls() -> tuple[str, str]:
    """(dev database URL, redis URL) from env vars or the generated local .env."""
    env = {**_dotenv(), **os.environ}
    db = env.get("BSC_TEST_DATABASE_URL") or env.get("BSC_DATABASE_URL")
    rd = env.get("BSC_TEST_REDIS_URL") or env.get("BSC_REDIS_URL")
    if not db or not rd:
        pytest.skip("integration services not configured: run scripts/generate_dev_env.py and docker compose up -d")
    return db, rd


def build_settings(**overrides: Any) -> Settings:
    base: dict[str, Any] = {
        "environment": "test",
        "database_url": "postgresql+asyncpg://unused:unused@127.0.0.1:1/unused",
        "redis_url": "redis://127.0.0.1:1/0",
        "token_pepper": secrets.token_urlsafe(48),
        "jwt_signing_key": secrets.token_urlsafe(48),
        "local_keks": json.dumps({"kek-1": b64key()}),
        "active_kek_id": "kek-1",
        "blind_index_keys": json.dumps({"1": b64key()}),
        "log_json": True,
        "otp_provider": "mock",
    }
    base.update(overrides)
    return Settings(_env_file=None, **base)  # type: ignore[call-arg]


def _login_public_key() -> str:
    """A real RSA public key (the app parses it at start-up), with escaped newlines as it would be on one .env line."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    pem = rsa.generate_private_key(public_exponent=65537, key_size=2048).public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode()
    return pem.strip().replace("\n", "\\n")


TEST_LOGIN_PUBLIC_KEY = _login_public_key()


def staging_overrides(**extra: Any) -> dict[str, Any]:
    """Minimum settings a production-like environment accepts (no mock providers, https everywhere)."""
    return {
        "environment": "staging",
        "public_base_url": "https://staging.example.com",
        "identity_provider": "bigship",
        "bigship_identity_base_url": "https://identity.example.com",
        "bigship_login_public_key": TEST_LOGIN_PUBLIC_KEY,
        "vaas_connect_url": "https://vaas.example.com/checkout/connect",
        "otp_provider": "disabled",
        **extra,
    }


@pytest.fixture
def settings_factory() -> Callable[..., Settings]:
    return build_settings


@pytest.fixture
def settings() -> Settings:
    return build_settings()


@pytest.fixture
async def client_factory() -> AsyncIterator[Callable[..., Any]]:
    """Build an app + ASGI client for given settings. Engines are created lazily, so no DB is contacted unless used."""
    containers: list[Container] = []
    clients: list[httpx.AsyncClient] = []

    async def make(settings: Settings | None = None, configure: Callable[[Any], None] | None = None) -> httpx.AsyncClient:
        s = settings or build_settings()
        container = Container.build(s)
        containers.append(container)
        app = create_app(s, container=container)
        if configure:
            configure(app)
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver")
        clients.append(client)
        return client

    yield make
    for c in clients:
        await c.aclose()
    for ct in containers:
        await ct.close()
