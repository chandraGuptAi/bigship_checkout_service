import secrets
import uuid

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from app.core.logging import request_id_var
from app.modules.audit.interfaces import AuditEntry
from app.modules.audit.models import AuditLog
from app.modules.audit.repository import AuditRepository
from app.modules.audit.service import AuditService

PEPPER = secrets.token_bytes(32)


async def _write(engine: AsyncEngine, entry: AuditEntry) -> uuid.UUID:
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as s, s.begin():
        return await AuditService(s, pepper=PEPPER).record(entry)


async def test_record_redacts_metadata_and_hashes_ip(engine: AsyncEngine) -> None:
    merchant = uuid.uuid4()
    token = request_id_var.set("req-audit-0001")
    try:
        row_id = await _write(
            engine,
            AuditEntry(
                actor_type="merchant_user",
                actor_id="u-1",
                merchant_id=merchant,
                action="store.disconnect",
                resource_type="store",
                resource_id="s-1",
                outcome="success",
                client_ip="203.0.113.9",
                metadata={"reason": "merchant_request", "phone": "+919820012345", "refresh_token": "bscr_x"},
            ),
        )
    finally:
        request_id_var.reset(token)

    factory = async_sessionmaker(engine)
    async with factory() as s:
        row = await s.get(AuditLog, row_id)
        assert row is not None
        assert row.request_id == "req-audit-0001"
        assert row.metadata_ == {"reason": "merchant_request", "phone": "[REDACTED]", "refresh_token": "[REDACTED]"}
        assert row.ip_hash and "203.0.113.9" not in row.ip_hash
        rows = await AuditRepository(s).list_for_merchant(merchant)
        assert [r.id for r in rows] == [row_id]


@pytest.mark.parametrize(
    "stmt",
    [
        "UPDATE audit_logs SET outcome = 'failure' WHERE id = :id",
        "DELETE FROM audit_logs WHERE id = :id",
        "TRUNCATE audit_logs",
    ],
)
async def test_audit_log_is_append_only(engine: AsyncEngine, stmt: str) -> None:
    row_id = await _write(engine, AuditEntry(actor_type="system", action="t", resource_type="t", outcome="success"))
    async with engine.connect() as conn:
        with pytest.raises(DBAPIError) as exc:
            await conn.execute(text(stmt), {"id": row_id} if ":id" in stmt else {})
        assert "append-only" in str(exc.value)
        await conn.rollback()
    async with engine.connect() as conn:
        assert (await conn.execute(select(AuditLog.id).where(AuditLog.id == row_id))).scalar_one() == row_id


async def test_check_constraints(engine: AsyncEngine) -> None:
    async with engine.connect() as conn:
        with pytest.raises(DBAPIError):
            await conn.execute(
                text(
                    "INSERT INTO audit_logs (id, actor_type, action, resource_type, outcome) "
                    "VALUES (:id, 'hacker', 'a', 'r', 'success')"
                ),
                {"id": uuid.uuid4()},
            )
        await conn.rollback()
