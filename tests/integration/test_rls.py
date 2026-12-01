"""PostgreSQL row-level security, verified with the restricted runtime role (never the superuser)."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine

from tests.integration.conftest import APP_ROLE
from tests.integration.phase2 import Harness


async def test_runtime_role_is_restricted(app_database_url: str) -> None:
    eng = create_async_engine(app_database_url)
    try:
        async with eng.connect() as c:
            row = (await c.execute(text("SELECT current_user, rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user"))).one()
            assert row == (APP_ROLE, False, False)
            forced = (await c.execute(text("SELECT count(*) FROM pg_class WHERE relforcerowsecurity AND relname = 'stores'"))).scalar()
            assert forced == 1
    finally:
        await eng.dispose()


async def test_rls_isolates_merchants_at_the_database_layer(harness: Harness, app_database_url: str) -> None:
    a = await harness.connect("RLS_A")
    b = await harness.connect("RLS_B")
    eng = create_async_engine(app_database_url, pool_size=1, max_overflow=0)  # one pooled connection: proves no leakage
    try:
        async with eng.connect() as c:
            # No tenant context: nothing is visible, even with no WHERE clause at all.
            assert (await c.execute(text("SELECT count(*) FROM stores"))).scalar() == 0
            assert (await c.execute(text("SELECT count(*) FROM store_credentials"))).scalar() == 0
            await c.rollback()

            merchant_a = (await c.execute(text("SELECT merchant_id FROM stores"))).all()
            assert merchant_a == []
            await c.rollback()

        async with eng.connect() as c:
            async with c.begin():
                await c.execute(text("SELECT set_config('app.tenant_bypass', 'on', true)"))
                mid_a = (await c.execute(text("SELECT merchant_id FROM stores WHERE id = :s"), {"s": uuid.UUID(a.store_id)})).scalar()
                mid_b = (await c.execute(text("SELECT merchant_id FROM stores WHERE id = :s"), {"s": uuid.UUID(b.store_id)})).scalar()
            async with c.begin():
                await c.execute(text("SELECT set_config('app.current_merchant_id', :m, true)"), {"m": str(mid_a)})
                ids = {str(r[0]) for r in (await c.execute(text("SELECT id FROM stores"))).all()}
                assert ids == {a.store_id}
                # WITH CHECK: cannot write a row for another tenant.
                with pytest.raises(DBAPIError, match="row-level security"):
                    async with c.begin_nested():
                        await c.execute(text("UPDATE stores SET merchant_id = :b WHERE id = :s"), {"b": mid_b, "s": uuid.UUID(a.store_id)})
            # Same pooled connection, next transaction: the tenant setting must be gone.
            async with c.begin():
                assert (await c.execute(text("SELECT count(*) FROM stores"))).scalar() == 0
                assert (await c.execute(text("SELECT current_setting('app.current_merchant_id', true)"))).scalar() in (None, "")
    finally:
        await eng.dispose()


async def test_every_tenant_table_has_forced_rls(owner_engine) -> None:  # type: ignore[no-untyped-def]
    expected = {"merchants", "stores", "plugin_installations", "plugin_downloads", "plugin_heartbeats", "authorization_requests",
                "authorization_codes", "refresh_token_families", "store_credentials", "subscriptions", "entitlements", "module_configurations",
                "address_assessments", "address_assessment_reasons", "address_reviews", "address_review_actions"}
    async with owner_engine.connect() as c:
        rows = (await c.execute(text("SELECT relname FROM pg_class WHERE relrowsecurity AND relforcerowsecurity AND relkind = 'r'"))).all()
        assert expected <= {r[0] for r in rows}
        policies = (await c.execute(text("SELECT tablename FROM pg_policies WHERE policyname = 'tenant_isolation'"))).all()
        assert expected <= {r[0] for r in policies}
