"""OTP challenges: generation, delivery, verification.

Security properties (tested in tests/integration/test_phase3_identity.py):

* Codes are CSPRNG, 6+ digits (D5). Only ``HMAC(pepper, challenge_id ':' code)`` is stored, never the code.
* Send answers identically whether or not the phone belongs to a known customer (no enumeration). No customer
  row is created before a successful verification.
* Limits: resend cooldown and hourly/daily caps per phone, per store, per shopper IP (store-asserted, so only a
  secondary control) and per checkout session. Redis down means **fail closed** with ``fallback: true``.
* SMS cost caps: a daily cap per store and a service-wide daily budget (``otp_send_global_day``). When the budget
  is used up, send answers 503 with ``fallback: true`` so checkout continues without OTP.
* Verification is one conditional ``UPDATE ... RETURNING``: it counts the attempt, burns the challenge after
  ``max_attempts``, and consumes it exactly once under concurrency (replay returns the generic failure).
* A challenge is bound to the store and to the store's checkout session (an opaque value the connector derives
  from the WooCommerce session), so a code cannot be redeemed from another store or another browser session.
* Failed attempts are committed before the error response, so an attacker cannot reset the counter by
  triggering a rollback.
"""

from __future__ import annotations

import ipaddress
import logging
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from redis.exceptions import RedisError
from sqlalchemy import case, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.encryption import BlindIndexer, EnvelopeCipher
from app.core.exceptions import AppError, DependencyUnavailable, ValidationFailed
from app.core.rate_limit import RateLimiter
from app.core.security import generate_numeric_code, hash_secret
from app.modules.customer_identity.interfaces import CustomerSession, OtpDeliveryError, OtpMessage, OtpPurpose, OtpSender
from app.modules.customer_identity.models import OtpChallenge
from app.modules.customer_identity.phone import InvalidPhone, normalise_phone
from app.modules.customer_identity.service import CustomerIdentityService, phone_index_purpose
from app.shared.ids import uuid7

logger = logging.getLogger("app.customer_identity.otp")


class OtpInvalid(AppError):
    status_code = 400
    code = "otp_invalid"
    message = "The code is incorrect or has expired. Request a new code."


class OtpUnavailable(DependencyUnavailable):
    code = "otp_unavailable"
    message = "Phone verification is temporarily unavailable. Continue with normal checkout."


@dataclass(frozen=True, slots=True)
class OtpSendResult:
    challenge_id: uuid.UUID
    expires_in_s: int
    resend_after_s: int


@dataclass(frozen=True, slots=True)
class OtpVerified:
    purpose: OtpPurpose
    phone_e164: str
    session_family_id: uuid.UUID | None


def challenge_context(challenge_id: uuid.UUID) -> str:
    return f"otp_challenges.phone_enc|{challenge_id}"


def shopper_ip_subject(raw: str | None, *, pepper: bytes) -> str | None:
    """Keyed hash of the store-asserted shopper IP, or None when absent/invalid (then only other limits apply)."""
    if not raw:
        return None
    try:
        ip = ipaddress.ip_address(raw.strip())
    except ValueError:
        return None
    return hash_secret(str(ip), pepper=pepper, purpose="shopper-ip")[:32]


UsageHook = Callable[[str, str], Awaitable[None]]  # (metric, idempotency_key)


class OtpService:
    def __init__(
        self, session: AsyncSession, *, settings: Settings, cipher: EnvelopeCipher, indexer: BlindIndexer,
        limiter: RateLimiter, sender: OtpSender | None, pepper: bytes,
    ) -> None:
        self._s = session
        self._settings = settings
        self._cipher = cipher
        self._idx = indexer
        self._limiter = limiter
        self._sender = sender
        self._pepper = pepper

    # ----------------------------------------------------------------------------------------------- helpers
    def checkout_binding(self, store_id: uuid.UUID, checkout_session: str) -> str:
        return hash_secret(f"{store_id}|{checkout_session}", pepper=self._pepper, purpose="otp-checkout-binding")

    def _code_hash(self, challenge_id: uuid.UUID, code: str) -> str:
        return hash_secret(f"{challenge_id}:{code}", pepper=self._pepper, purpose="otp")

    def _new_code(self) -> str:
        fixed = self._settings.otp_dev_fixed_code
        if fixed is not None and not self._settings.is_production_like:  # config refuses it outside local/test too
            return fixed.get_secret_value()
        return generate_numeric_code(self._settings.otp_length)

    async def _limit(self, name: str, subject: str, *, limit: int, window_s: int) -> None:
        try:
            await self._limiter.enforce(name, subject, limit=limit, window_s=window_s)
        except RedisError as exc:
            raise OtpUnavailable() from exc

    async def _budget(self) -> None:
        """Service-wide daily SMS budget. Exhausted means OTP is unavailable (checkout falls back), not a 429."""
        try:
            result = await self._limiter.hit("otp_send_global_d", "all", limit=self._settings.otp_send_global_day, window_s=86_400)
        except RedisError as exc:
            raise OtpUnavailable() from exc
        if not result.allowed:
            if result.count == result.limit + 1:  # log once per window, not on every refused request
                logger.error("daily SMS budget exhausted", extra={"ctx": {"limit": result.limit}})
            raise OtpUnavailable(code="otp_budget_exhausted")

    # -------------------------------------------------------------------------------------------------- send
    async def send(
        self, *, merchant_id: uuid.UUID, store_id: uuid.UUID, phone: str | None, checkout_session: str,
        purpose: OtpPurpose = "login", customer: CustomerSession | None = None, shopper_ip: str | None = None,
        on_usage: UsageHook | None = None,
    ) -> OtpSendResult:
        s = self._settings
        if self._sender is None:
            raise OtpUnavailable()
        if purpose == "reauth":
            # Step-up goes to the phone already on file; the caller cannot redirect it to another number.
            if customer is None:
                raise OtpInvalid()
            e164 = await CustomerIdentityService(self._s, self._cipher, self._idx).phone_of(customer.customer_id)
            if e164 is None:
                raise OtpInvalid()
        else:
            try:
                e164 = normalise_phone(phone or "", allowed_country_codes=s.otp_country_codes())
            except InvalidPhone as exc:
                raise ValidationFailed(details=[{"field": "phone", "issue": exc.issue}]) from exc

        bidx = self._idx.compute(e164, purpose=phone_index_purpose(merchant_id))
        subject = bidx.rsplit(":", 1)[1][:40]
        await self._limit("otp_send_cooldown", f"{store_id}.{subject}", limit=1, window_s=s.otp_resend_cooldown_s)
        await self._limit("otp_send_phone_h", subject, limit=s.otp_send_per_phone_hour, window_s=3_600)
        await self._limit("otp_send_phone_d", subject, limit=s.otp_send_per_phone_day, window_s=86_400)
        await self._limit("otp_send_store_m", str(store_id), limit=s.otp_send_per_store_minute, window_s=60)
        binding = self.checkout_binding(store_id, checkout_session)
        await self._limit("otp_send_checkout", binding[:40], limit=s.otp_send_per_checkout_10min, window_s=600)
        ip_subject = shopper_ip_subject(shopper_ip, pepper=self._pepper)
        if ip_subject:
            await self._limit("otp_send_ip_h", ip_subject, limit=s.otp_send_per_ip_hour, window_s=3_600)
        # SMS cost caps, checked last so requests stopped by the limits above do not use up the budget.
        await self._limit("otp_send_store_d", str(store_id), limit=s.otp_send_per_store_day, window_s=86_400)
        await self._budget()

        now = datetime.now(UTC)
        # A new code supersedes earlier pending ones for this phone at this store (resend).
        await self._s.execute(
            update(OtpChallenge)
            .where(OtpChallenge.store_id == store_id, OtpChallenge.phone_bidx == bidx, OtpChallenge.status == "pending")
            .values(status="superseded")
        )
        challenge_id = uuid7()
        code = self._new_code()
        self._s.add(
            OtpChallenge(
                id=challenge_id, merchant_id=merchant_id, store_id=store_id, purpose=purpose, phone_bidx=bidx,
                phone_enc=self._cipher.encrypt(e164, context=challenge_context(challenge_id)), checkout_binding=binding,
                session_family_id=customer.family_id if (purpose == "reauth" and customer) else None,
                code_hash=self._code_hash(challenge_id, code), attempts=0, max_attempts=s.otp_max_attempts,
                status="pending", created_at=now, expires_at=now + timedelta(seconds=s.otp_ttl_s), ip_hash=ip_subject,
            )
        )
        await self._s.flush()
        if on_usage is not None:
            await on_usage("otp_send", f"otp_send:{challenge_id}")  # quota check happens before the SMS is sent
        try:
            await self._sender.send(
                OtpMessage(phone_e164=e164, code=code, ttl_s=s.otp_ttl_s, purpose=purpose, merchant_id=merchant_id,
                           store_id=store_id, challenge_id=challenge_id)
            )
        except OtpDeliveryError as exc:
            logger.warning("otp delivery failed", extra={"ctx": {"provider": self._sender.name}})
            raise OtpUnavailable(code="otp_delivery_unavailable") from exc
        return OtpSendResult(challenge_id, s.otp_ttl_s, s.otp_resend_cooldown_s)

    # ------------------------------------------------------------------------------------------------ verify
    async def verify(
        self, *, store_id: uuid.UUID, challenge_id: uuid.UUID, code: str, checkout_session: str, shopper_ip: str | None = None,
    ) -> OtpVerified:
        s = self._settings
        await self._limit("otp_verify_store_m", str(store_id), limit=s.otp_send_per_store_minute * 5, window_s=60)
        ip_subject = shopper_ip_subject(shopper_ip, pepper=self._pepper)
        if ip_subject:
            await self._limit("otp_verify_ip", ip_subject, limit=s.otp_verify_per_ip_10min, window_s=600)

        now = datetime.now(UTC)
        presented = self._code_hash(challenge_id, code)
        binding = self.checkout_binding(store_id, checkout_session)
        match = OtpChallenge.code_hash == presented
        # One statement: count the attempt, then either consume (match) or burn after the last allowed attempt.
        result = await self._s.execute(
            update(OtpChallenge)
            .where(
                OtpChallenge.id == challenge_id,
                OtpChallenge.store_id == store_id,
                OtpChallenge.checkout_binding == binding,
                OtpChallenge.status == "pending",
                OtpChallenge.expires_at > now,
                OtpChallenge.attempts < OtpChallenge.max_attempts,
            )
            .values(
                attempts=OtpChallenge.attempts + 1,
                status=case(
                    (match, "verified"),
                    (OtpChallenge.attempts + 1 >= OtpChallenge.max_attempts, "failed"),
                    else_="pending",
                ),
                consumed_at=case((match, now), else_=OtpChallenge.consumed_at),
            )
            .returning(OtpChallenge.status, OtpChallenge.purpose, OtpChallenge.phone_enc, OtpChallenge.session_family_id)
        )
        row = result.one_or_none()
        if row is None or row.status != "verified":
            await self._s.commit()  # the counted attempt must persist even though the response is an error
            raise OtpInvalid()
        e164 = self._cipher.decrypt(row.phone_enc, context=challenge_context(challenge_id))
        return OtpVerified(purpose=row.purpose, phone_e164=e164, session_family_id=row.session_family_id)
