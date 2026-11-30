"""DEVELOPMENT-ONLY OTP provider.

Nothing is sent. The latest code per phone is kept in a Redis "dev inbox" for the OTP lifetime so local tests and
a developer can complete the flow through ``/dev/mock-otp/*`` (mounted only in local/test). The code is never
logged, and the inbox key is a keyed hash of the phone, not the phone itself.
"""

from __future__ import annotations

import json
import time
import uuid

from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.core.redis import key as rkey
from app.core.security import hash_secret
from app.modules.customer_identity.interfaces import OtpDelivery, OtpDeliveryError, OtpMessage


def inbox_key(phone_e164: str, *, pepper: bytes) -> str:
    return rkey("devotp", hash_secret(phone_e164, pepper=pepper, purpose="dev-otp-inbox")[:40])


class MockOtpSender:
    name = "mock"

    def __init__(self, redis: Redis, *, pepper: bytes) -> None:
        self._redis = redis
        self._pepper = pepper
        self.fail_next = False  # tests flip this to simulate a provider outage

    async def send(self, message: OtpMessage) -> OtpDelivery:
        if self.fail_next:
            self.fail_next = False
            raise OtpDeliveryError("mock provider failure")
        record = {"code": message.code, "challenge_id": str(message.challenge_id), "store_id": str(message.store_id),
                  "purpose": message.purpose, "sent_at": int(time.time())}
        try:
            await self._redis.set(inbox_key(message.phone_e164, pepper=self._pepper), json.dumps(record), ex=message.ttl_s)
        except RedisError as exc:
            raise OtpDeliveryError("mock inbox unavailable") from exc
        return OtpDelivery(provider=self.name, accepted=True, provider_ref=f"mock-{uuid.uuid4().hex[:12]}")

    async def read_inbox(self, phone_e164: str) -> dict | None:
        raw = await self._redis.get(inbox_key(phone_e164, pepper=self._pepper))
        return json.loads(raw) if raw else None
