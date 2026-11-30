from __future__ import annotations

import uuid
from collections.abc import Sequence

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.audit.models import AuditLog


class AuditRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def add(self, row: AuditLog) -> uuid.UUID:
        self._session.add(row)
        await self._session.flush()
        return row.id

    async def list_for_merchant(self, merchant_id: uuid.UUID, *, limit: int = 50) -> Sequence[AuditLog]:
        stmt = (
            select(AuditLog)
            .where(AuditLog.merchant_id == merchant_id)
            .order_by(AuditLog.occurred_at.desc(), AuditLog.id.desc())
            .limit(min(limit, 200))
        )
        return (await self._session.scalars(stmt)).all()
