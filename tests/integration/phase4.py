"""Phase 4 helpers: the SYNTHETIC PIN directory fixture (never official data) imported through the real importer."""

from __future__ import annotations

from pathlib import Path

import pytest

from app.core.exceptions import Conflict
from app.modules.address_intelligence.directory import CACHE, PinDirectory
from app.modules.address_intelligence.importer import import_csv
from tests.conftest import ROOT

FIXTURE = ROOT / "tests" / "fixtures" / "postal" / "synthetic_pin_directory.csv"
FIXTURE_VERSION = "synthetic-fixture-v2"
FIXTURE_BYTES = Path(FIXTURE).read_bytes()  # read once at import time (not inside async code)


async def ensure_fixture_active(session_factory) -> None:  # type: ignore[no-untyped-def]
    """Import (once) and activate the synthetic fixture with the runtime role, exactly like the maintenance script."""
    async with session_factory() as s, s.begin():
        try:
            await import_csv(s, FIXTURE_BYTES, version=FIXTURE_VERSION, kind="synthetic_fixture",
                             source="BigShip synthetic test fixture", license="Synthetic test data (no external source)")
        except Conflict:
            pass
    async with session_factory() as s, s.begin():
        await PinDirectory(s).activate(FIXTURE_VERSION)
    CACHE.clear()


@pytest.fixture
async def postal_fixture(harness):  # type: ignore[no-untyped-def]
    await ensure_fixture_active(harness.container.session_factory)
    yield
    CACHE.clear()


# ------------------------------------------------------------------------------------- Phase 4G API helpers
import uuid as _uuid  # noqa: E402
from dataclasses import dataclass  # noqa: E402
from typing import Any  # noqa: E402

import httpx  # noqa: E402

from tests.integration.phase2 import V1, Connection, Harness, mock_merchant  # noqa: E402

GOOD_ADDRESS = {"first_name": "Test", "last_name": "Customer", "line1": "Flat 12, Sea Breeze Apartments, 14th Road",
                "line2": "Hill Road, Bandra West", "city": "Mumbai", "state": "MH", "pincode": "400050", "country": "IN"}
WEAK_ADDRESS = {"line1": "near temple", "city": "Pune", "state": "MH", "pincode": "400050", "country": "IN"}
FIXABLE_ADDRESS = {"line1": "Flat 12, Sea Breeze Apartments, 14th Road", "line2": "Hill Road", "city": "Mumbay", "state": "Maharashtra",
                   "pincode": "400 050", "country": "IN"}
AI = f"{V1}/address-intelligence"


@dataclass
class AiStore:
    h: Harness
    ref: str
    conn: Connection

    @property
    def headers(self) -> dict[str, str]:
        return self.conn.headers

    @property
    def merchant(self) -> dict[str, str]:
        return mock_merchant(self.ref)

    async def configure(self, product: str = "ADDRESS_INTELLIGENCE", enabled: bool = True, **settings: Any) -> httpx.Response:
        cfg = await self.h.c.get(f"{V1}/stores/{self.conn.store_id}/config", headers=self.merchant)
        body: dict[str, Any] = {"enabled": enabled}
        if settings:
            body["settings"] = settings
        return await self.h.c.patch(f"{V1}/stores/{self.conn.store_id}/config", headers={**self.merchant, "If-Match": cfg.headers["etag"]},
                                    json={"modules": {product: body}})

    async def post(self, path: str, body: dict[str, Any], **headers: str) -> httpx.Response:
        return await self.h.c.post(f"{AI}{path}", json=body, headers={**self.headers, **headers})

    async def get(self, path: str, *, as_merchant: bool = False, **params: Any) -> httpx.Response:
        return await self.h.c.get(f"{AI}{path}", params=params, headers=self.merchant if as_merchant else self.headers)

    async def order(self, address: dict[str, Any] = WEAK_ADDRESS, order_ref: str | None = None) -> httpx.Response:
        return await self.post("/orders/assess", {"order_ref": order_ref or f"wc-{_uuid.uuid4().hex[:8]}", "address": address})


async def make_ai_store(h: Harness, ref: str, *, products: tuple[str, ...] = ("ADDRESS_INTELLIGENCE",), quota: dict[str, int] | None = None,
                        **settings: Any) -> AiStore:
    """Connected, ACTIVE store with (MOCK VaaS) subscriptions for ``products`` and those modules enabled."""
    for p in products:
        kw: dict[str, Any] = {"quota": quota} if quota and p == "ADDRESS_INTELLIGENCE" else {}
        assert (await h.mock_vaas_subscription(ref, p, **kw)).status_code == 200
    conn = await h.connect(ref)
    await h.c.get(f"{V1}/stores/{conn.store_id}/config", headers=conn.headers)
    store = AiStore(h, ref, conn)
    for p in products:
        r = await store.configure(p, **(settings if p == "ADDRESS_INTELLIGENCE" else {}))
        assert r.status_code == 200, r.text
    assert (await h.heartbeat(conn)).status_code == 200
    act = await h.activate(conn)
    assert act.status_code == 200 and act.json()["activated"] is True, act.text
    return store
