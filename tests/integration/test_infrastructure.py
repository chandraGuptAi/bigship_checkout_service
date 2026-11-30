import asyncio
import secrets
import uuid

import pytest
from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from app.core.database import tenant_scope
from app.core.exceptions import RateLimited
from app.core.rate_limit import RateLimiter
from tests.conftest import build_settings, service_urls


async def test_readiness_with_real_dependencies(client_factory, migrated_db: str) -> None:
    _, redis_url = service_urls()
    c = await client_factory(build_settings(database_url=migrated_db, redis_url=redis_url))
    r = await c.get("/health/ready")
    assert r.status_code == 200, r.text
    assert r.json() == {"status": "ready", "checks": {"database": "ok", "redis": "ok"}}


async def test_rate_limiter_is_atomic_under_concurrency(redis_client: Redis) -> None:
    limiter = RateLimiter(redis_client)
    subject = secrets.token_hex(8)
    results = await asyncio.gather(*(limiter.hit("otp_send", subject, limit=10, window_s=30) for _ in range(50)))
    assert sum(r.allowed for r in results) == 10
    assert all(1 <= r.retry_after_s <= 30 for r in results)
    ttl = await redis_client.pttl(f"bsc:rl:otp_send:{subject}")
    assert 0 < ttl <= 30_000


async def test_rate_limiter_enforce_raises_with_retry_after(redis_client: Redis) -> None:
    limiter = RateLimiter(redis_client)
    subject = secrets.token_hex(8)
    await limiter.enforce("t", subject, limit=1, window_s=5)
    with pytest.raises(RateLimited) as exc:
        await limiter.enforce("t", subject, limit=1, window_s=5)
    assert 1 <= int(exc.value.headers["Retry-After"]) <= 5


async def test_tenant_scope_is_transaction_local(engine: AsyncEngine) -> None:
    factory = async_sessionmaker(engine)
    merchant = uuid.uuid4()
    async with factory() as s:
        async with s.begin():
            await tenant_scope(s, merchant)
            value = (await s.execute(text("SELECT current_setting('app.current_merchant_id', true)"))).scalar()
            assert value == str(merchant)
        # Next transaction on the same pooled connection: the setting must not leak.
        async with s.begin():
            value = (await s.execute(text("SELECT current_setting('app.current_merchant_id', true)"))).scalar()
            assert value in (None, "")
    with pytest.raises(TypeError):
        async with factory() as s:
            await tenant_scope(s, "not-a-uuid")  # type: ignore[arg-type]
