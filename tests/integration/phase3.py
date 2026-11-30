"""Phase 3 (Address Fill) integration helpers on top of the Phase 2 harness.

Real PostgreSQL (runtime role, RLS) and Redis. Mocked: VaaS (merchant login, subscriptions) and the OTP provider
(``MockOtpSender`` keeps the code in a Redis dev inbox instead of sending an SMS). All data is synthetic.
"""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from typing import Any

import httpx
import pytest
from sqlalchemy import text

from tests.integration.phase2 import V1, Connection, Harness, mock_merchant


@pytest.fixture
async def address_fill_available(owner_engine):  # type: ignore[no-untyped-def]
    """Mark ADDRESS_FILL implemented for the test, then restore the migration's value.

    Every store's config_version is bumped both ways so no cached access survives (ADR-007).
    """
    async with owner_engine.begin() as c:
        original = (await c.execute(text("SELECT implementation_status FROM products WHERE code = 'ADDRESS_FILL'"))).scalar()
        await c.execute(text("UPDATE products SET implementation_status = 'available' WHERE code = 'ADDRESS_FILL'"))
        await c.execute(text("UPDATE stores SET config_version = config_version + 1"))
    yield
    async with owner_engine.begin() as c:
        await c.execute(text("UPDATE products SET implementation_status = :o WHERE code = 'ADDRESS_FILL'"), {"o": original})
        await c.execute(text("UPDATE stores SET config_version = config_version + 1"))


def synthetic_phone() -> str:
    """A syntactically valid Indian mobile number from a reserved-looking test range (synthetic data only)."""
    return "+9199" + f"{secrets.randbelow(10**8):08d}"


def checkout_session() -> str:
    return secrets.token_urlsafe(24)


@dataclass
class AfStore:
    h: Harness
    ref: str
    conn: Connection

    @property
    def headers(self) -> dict[str, str]:
        return self.conn.headers

    def with_customer(self, token: str, **extra: str) -> dict[str, str]:
        return {**self.conn.headers, "X-BigShip-Customer-Session": token, **extra}

    async def otp_send(self, phone: str | None, cs: str, *, purpose: str = "login", headers: dict[str, str] | None = None) -> httpx.Response:
        body: dict[str, Any] = {"checkout_session": cs, "purpose": purpose}
        if phone is not None:
            body["phone"] = phone
        return await self.h.c.post(f"{V1}/customers/otp/send", json=body, headers=headers or self.headers)

    async def clear_cooldowns(self) -> None:
        """Simulate the resend cooldown elapsing (tests only; the limiter itself is tested separately)."""
        redis = self.h.container.redis
        keys = [k async for k in redis.scan_iter(match="bsc:rl:otp_send_cooldown:*")]
        if keys:
            await redis.delete(*keys)

    async def inbox_code(self, phone: str) -> str:
        record = await self.h.container.otp_sender.read_inbox(phone)
        assert record is not None, "mock OTP inbox is empty"
        return str(record["code"])

    async def otp_verify(self, challenge_id: str, code: str, cs: str, *, headers: dict[str, str] | None = None) -> httpx.Response:
        return await self.h.c.post(f"{V1}/customers/otp/verify", json={"challenge_id": challenge_id, "code": code, "checkout_session": cs},
                                   headers=headers or self.headers)

    async def login(self, phone: str | None = None) -> tuple[str, str]:
        """Full OTP login. Returns ``(session_token, phone)``."""
        phone = phone or synthetic_phone()
        cs = checkout_session()
        sent = await self.otp_send(phone, cs)
        assert sent.status_code == 202, sent.text
        code = await self.inbox_code(phone)
        r = await self.otp_verify(sent.json()["challenge_id"], code, cs)
        assert r.status_code == 200, r.text
        return r.json()["session_token"], phone

    async def configure(self, **settings: Any) -> httpx.Response:
        cfg = await self.h.c.get(f"{V1}/stores/{self.conn.store_id}/config", headers=mock_merchant(self.ref))
        return await self.h.c.patch(f"{V1}/stores/{self.conn.store_id}/config",
                                    headers={**mock_merchant(self.ref), "If-Match": cfg.headers["etag"]},
                                    json={"modules": {"ADDRESS_FILL": {"enabled": True, "settings": settings}}})


async def make_af_store(h: Harness, ref: str, *, quota: dict[str, int] | None = None, site: str | None = None) -> AfStore:
    """Connected, ACTIVE store with a (MOCK VaaS) Address Fill subscription and the module enabled by the merchant."""
    kw: dict[str, Any] = {"quota": quota} if quota else {}
    assert (await h.mock_vaas_subscription(ref, "ADDRESS_FILL", **kw)).status_code == 200
    conn = await h.connect(ref, site)
    await h.c.get(f"{V1}/stores/{conn.store_id}/config", headers=conn.headers)  # AUTHORIZED -> CONFIGURING
    store = AfStore(h, ref, conn)
    assert (await store.configure()).status_code == 200
    assert (await h.heartbeat(conn)).status_code == 200
    act = await h.activate(conn)
    assert act.status_code == 200 and act.json()["activated"] is True, act.text
    return store
