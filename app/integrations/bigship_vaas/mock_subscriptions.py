"""Development-only mock VaaS subscription adapter.

Builds the same signed webhook events a real VaaS would send (proposed contract), so local runs exercise the real
verification and processing path. Every event it builds is marked ``identity_provider="mock"``, and the receiver
refuses those in staging and production.
"""

from __future__ import annotations

import json
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from app.core.security import sign_webhook


def subscription_event(
    *, merchant_ref: str, product_code: str, status: str, environment: str = "sandbox",
    period_days: int = 30, grace_days: int | None = None, version: int | None = None,
    subscription_ref: str | None = None, features: dict[str, bool] | None = None, quota: dict[str, int] | None = None,
    identity_provider: str = "mock",
) -> dict[str, Any]:
    now = datetime.now(UTC)
    end = now + timedelta(days=period_days)
    return {
        "event_id": f"evt_mock_{uuid.uuid4().hex}",
        "event_type": "subscription.updated",
        "occurred_at": now.isoformat(),
        "data": {
            "vaas_subscription_ref": subscription_ref or f"mock-sub:{merchant_ref}:{product_code}:{environment}",
            "bigship_merchant_ref": merchant_ref,
            "identity_provider": identity_provider,
            "product_code": product_code,
            "environment": environment,
            "status": status,
            "current_period_start": now.isoformat(),
            "current_period_end": end.isoformat() if status in ("active", "grace") else now.isoformat(),
            "grace_until": (now + timedelta(days=grace_days)).isoformat() if grace_days else None,
            "features": features or {},
            "quota": quota or {},
            "version": version or time.time_ns() // 1_000,
        },
    }


def signed(event: dict[str, Any], secret: bytes) -> tuple[bytes, str]:
    body = json.dumps(event, separators=(",", ":")).encode()
    return body, sign_webhook(body, secret)
