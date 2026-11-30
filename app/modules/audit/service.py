from __future__ import annotations

import json
import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import redact, request_id_var
from app.core.security import hash_secret
from app.modules.audit.interfaces import AuditEntry
from app.modules.audit.models import AuditLog
from app.modules.audit.repository import AuditRepository

_MAX_METADATA_BYTES = 4_096


class AuditService:
    """Writes audit records inside the caller's transaction, so the record commits or rolls back with the action."""

    def __init__(self, session: AsyncSession, *, pepper: bytes) -> None:
        self._repo = AuditRepository(session)
        self._pepper = pepper

    async def record(self, entry: AuditEntry) -> uuid.UUID:
        metadata = redact(entry.metadata)
        if len(json.dumps(metadata, default=str)) > _MAX_METADATA_BYTES:
            metadata = {"truncated": True}
        row = AuditLog(
            actor_type=entry.actor_type,
            actor_id=entry.actor_id,
            merchant_id=entry.merchant_id,
            store_id=entry.store_id,
            action=entry.action,
            resource_type=entry.resource_type,
            resource_id=entry.resource_id,
            outcome=entry.outcome,
            request_id=request_id_var.get(),
            ip_hash=hash_secret(entry.client_ip, pepper=self._pepper, purpose="audit-ip") if entry.client_ip else None,
            metadata_=metadata,
        )
        return await self._repo.add(row)
