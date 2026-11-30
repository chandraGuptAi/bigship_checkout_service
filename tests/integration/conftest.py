from __future__ import annotations

import json
import os
import secrets
import subprocess
import sys
from collections.abc import AsyncIterator

import asyncpg
import pytest
from redis.asyncio import Redis
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from tests.conftest import ROOT, service_urls

TEST_DB = "bsc_test"


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    for item in items:
        if "tests/integration" in item.nodeid.replace("\\", "/"):
            item.add_marker(pytest.mark.integration)


def _asyncpg_dsn(sa_url: str, database: str) -> str:
    u = make_url(sa_url).set(drivername="postgresql", database=database)
    return u.render_as_string(hide_password=False)


@pytest.fixture(scope="session")
def test_database_url() -> str:
    """Owner-role URL of the dedicated test database (migrations and DB inspection only)."""
    return make_url(owner_database_url()).set(database=TEST_DB).render_as_string(hide_password=False)


def run_alembic(db_url: str, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603  (fixed argv, no shell)
        [sys.executable, "-m", "alembic", "-x", f"db_url={db_url}", *args],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=120,
        env={k: v for k, v in os.environ.items() if not k.startswith("BSC_")},
    )


APP_ROLE = "bsc_test_app"
APP_ROLE_PASSWORD = secrets.token_urlsafe(24)


@pytest.fixture(scope="session")
async def migrated_db(test_database_url: str) -> str:
    owner_url = owner_database_url()
    try:
        admin = await asyncpg.connect(_asyncpg_dsn(owner_url, make_url(owner_url).database or "postgres"), timeout=5)
    except (OSError, asyncpg.PostgresError) as exc:
        pytest.skip(f"PostgreSQL not reachable ({type(exc).__name__}); run: docker compose up -d postgres redis")
    try:
        await admin.execute(f'DROP DATABASE IF EXISTS "{TEST_DB}" WITH (FORCE)')
        await admin.execute(f'CREATE DATABASE "{TEST_DB}"')
        # Runtime role exactly like production: LOGIN, not superuser, not owner, no BYPASSRLS.
        exists = await admin.fetchval("SELECT 1 FROM pg_roles WHERE rolname = $1", APP_ROLE)
        verb = "ALTER" if exists else "CREATE"
        await admin.execute(f"{verb} ROLE {APP_ROLE} LOGIN NOSUPERUSER NOBYPASSRLS PASSWORD '{APP_ROLE_PASSWORD}'")
    finally:
        await admin.close()
    owner = make_url(owner_url).username
    tdb = await asyncpg.connect(_asyncpg_dsn(owner_url, TEST_DB), timeout=5)
    try:
        await tdb.execute(f"GRANT USAGE ON SCHEMA public TO {APP_ROLE}")
        await tdb.execute(
            f"ALTER DEFAULT PRIVILEGES FOR ROLE {owner} IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO {APP_ROLE}"
        )
    finally:
        await tdb.close()
    result = run_alembic(test_database_url, "upgrade", "head")
    assert result.returncode == 0, result.stderr
    return test_database_url


def owner_database_url() -> str:
    """Migration/owner credentials (superuser locally). Used only for setup and for tests that inspect the DB."""
    from tests.conftest import _dotenv

    env = {**_dotenv(), **os.environ}
    url = env.get("BSC_MIGRATION_DATABASE_URL") or env.get("BSC_DATABASE_URL")
    if not url:
        pytest.skip("BSC_MIGRATION_DATABASE_URL not configured")
    return url


@pytest.fixture(scope="session")
def app_database_url(migrated_db: str) -> str:
    """Runtime-role URL for the test database: every app-level integration test goes through RLS."""
    return make_url(migrated_db).set(username=APP_ROLE, password=APP_ROLE_PASSWORD).render_as_string(hide_password=False)


@pytest.fixture(scope="session")
async def engine(migrated_db: str) -> AsyncIterator[AsyncEngine]:
    eng = create_async_engine(migrated_db, pool_size=5)
    yield eng
    await eng.dispose()


@pytest.fixture
async def session(engine: AsyncEngine) -> AsyncIterator[AsyncSession]:
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as s:
        yield s
        await s.rollback()


@pytest.fixture
async def harness(app_database_url: str, tmp_path, request):  # type: ignore[no-untyped-def]
    """App wired to the runtime role (RLS on), real Redis, mock VaaS, temporary artifact store."""
    import httpx

    from app.core.dependencies import Container
    from app.main import create_app
    from tests.conftest import build_settings
    from tests.integration.phase2 import Harness, make_signing_key

    _, redis_url = service_urls()
    webhook_secret = secrets.token_urlsafe(48)
    pem, pub = make_signing_key()
    overrides = dict(
        database_url=app_database_url, redis_url=redis_url, vaas_webhook_secrets=json.dumps([webhook_secret]),
        plugin_artifact_dir=str(tmp_path / "artifacts"), identity_cache_ttl_s=0,
    )
    overrides.update(getattr(request, "param", {}) or {})
    settings = build_settings(**overrides)
    container = Container.build(settings)
    app = create_app(settings, container=container)
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver")
    h = Harness(client, container, webhook_secret, pem, pub)
    h.app = app  # type: ignore[attr-defined]
    try:
        yield h
    finally:
        await client.aclose()
        await container.close()


@pytest.fixture(scope="session")
async def owner_engine(migrated_db: str) -> AsyncIterator[AsyncEngine]:
    """Superuser/owner engine for inspecting or manipulating state that tests must set up (e.g. expiring a code)."""
    eng = create_async_engine(migrated_db, pool_size=2)
    yield eng
    await eng.dispose()


@pytest.fixture(scope="session")
async def redis_client() -> AsyncIterator[Redis]:
    _, url = service_urls()
    client = Redis.from_url(url, socket_timeout=2)
    try:
        await client.ping()
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"Redis not reachable ({type(exc).__name__}); run: docker compose up -d redis")
    yield client
    await client.aclose()
