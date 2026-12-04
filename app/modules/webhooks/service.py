"""Inbound VaaS webhooks: signature → timestamp window → event-id dedupe → idempotent apply.

Envelope (proposed contract, REQUIREMENTS Q1)::

    {"event_id": "evt_…", "event_type": "subscription.updated", "occurred_at": "…", "data": {...SubscriptionEventData}}
"""

from __future__ import annotations

import hashlib
import logging
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, Field, ValidationError
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import system_context
from app.core.dependencies import Container
from app.core.exceptions import BadRequest, DependencyUnavailable, Unauthenticated
from app.core.security import SignatureError, verify_webhook
from app.modules.audit.interfaces import AuditEntry
from app.modules.audit.service import AuditService
from app.modules.merchant.service import MerchantService
from app.modules.store.service import StoreService
from app.modules.subscription.service import SubscriptionEventData, SubscriptionService
from app.modules.webhooks.models import WebhookEvent

logger = logging.getLogger("app.webhooks")


class VaasEnvelope(BaseModel):
    event_id: str = Field(min_length=4, max_length=128, pattern=r"^[A-Za-z0-9._:-]+$")
    event_type: str = Field(max_length=64)
    occurred_at: datetime
    data: dict[str, Any]


Outcome = Literal["processed", "ignored", "duplicate"]


class WebhookService:
    def __init__(self, session: AsyncSession, container: Container) -> None:
        self._s = session
        self._c = container

    def verify(self, signature_header: str | None, body: bytes) -> int:
        secrets_ = self._c.settings.vaas_webhook_secret_list()
        if not secrets_:
            raise DependencyUnavailable(code="webhook_not_configured", message="Webhook receiver is not configured.", fallback=False)
        try:
            return verify_webhook(signature_header, body, secrets_, tolerance_s=self._c.settings.webhook_tolerance_s)
        except SignatureError as exc:
            logger.warning("vaas webhook signature rejected")
            raise Unauthenticated(code="invalid_signature", message="Webhook signature verification failed.") from exc

    async def handle_vaas(self, body: bytes, signed_at: int) -> Outcome:
        try:
            env = VaasEnvelope.model_validate_json(body)
        except ValidationError as exc:
            raise BadRequest(code="invalid_payload", message="Malformed webhook payload.") from exc
        return await self.process(env, body_sha256=hashlib.sha256(body).hexdigest(), signed_at=signed_at, source_label="vaas")

    async def process(self, env: VaasEnvelope, *, body_sha256: str, signed_at: int, source_label: Literal["vaas", "mock"]) -> Outcome:
        async with system_context(self._s, reason="VaaS webhook applies merchant-level subscription state"):
            inserted = await self._s.execute(
                insert(WebhookEvent)
                .values(source="vaas", external_id=env.event_id, event_type=env.event_type, body_sha256=body_sha256,
                        signed_at=datetime.fromtimestamp(signed_at, tz=UTC), status="processed")
                .on_conflict_do_nothing(index_elements=["source", "external_id"])
                .returning(WebhookEvent.id)
            )
            event_row_id = inserted.scalar_one_or_none()
            if event_row_id is None:
                return "duplicate"  # replay within the signature window: acknowledged, not re-applied

            if env.event_type != "subscription.updated":
                await self._mark(event_row_id, "ignored", "unsupported_event_type")
                return "ignored"
            try:
                data = SubscriptionEventData.model_validate(env.data)
            except ValidationError:
                await self._mark(event_row_id, "failed", "invalid_subscription_data")
                return "ignored"
            if data.identity_provider == "mock" and (self._c.settings.is_production_like or self._c.settings.identity_provider != "mock"):
                await self._mark(event_row_id, "ignored", "mock_identity_not_allowed")
                return "ignored"
            source = "mock" if source_label == "mock" or data.identity_provider == "mock" else "vaas"
            merchant = await MerchantService(self._s).get_or_create_by_ref(data.identity_provider, data.bigship_merchant_ref)
            sub, changed = await SubscriptionService(self._s).apply(merchant.id, data, source=source)
            if not changed:
                await self._mark(event_row_id, "ignored", "stale_version")
                return "ignored"
            # Newly purchased or expired products reach installed plugins via the next config/entitlement sync.
            await StoreService(self._s, self._c.redis).bump_all_for_merchant(merchant.id, data.environment)
            await AuditService(self._s, pepper=self._c.pepper).record(AuditEntry(
                actor_type="service", actor_id=f"vaas{'-mock' if source == 'mock' else ''}", merchant_id=merchant.id,
                action="subscription.updated", resource_type="subscription", resource_id=data.vaas_subscription_ref,
                outcome="success", metadata={"product": data.product_code, "status": data.status, "env": data.environment, "source": source},
            ))
        return "processed"

    async def _mark(self, row_id, status: str, code: str) -> None:  # type: ignore[no-untyped-def]
        row = await self._s.get(WebhookEvent, row_id)
        if row:
            row.status, row.error_code = status, code
            await self._s.flush()
