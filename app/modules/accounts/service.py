from __future__ import annotations

import re
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import system_context
from app.core.exceptions import Conflict
from app.modules.accounts.models import MerchantAccount
from app.modules.merchant.service import MerchantService
from app.shared.ids import uuid7

EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9\-]+(\.[A-Za-z0-9\-]+)*\.[A-Za-z]{2,}$")
_MOBILE_RE = re.compile(r"^[6-9][0-9]{9}$")


def normalise_email(v: str) -> str:
    return v.strip().lower()


def normalise_mobile(v: str) -> str | None:
    """10-digit Indian mobile number from ``9876543210``, ``+91 98765-43210``, ``919876543210`` or ``09876543210``; else None."""
    digits = re.sub(r"[\s\-()]", "", v.strip())
    if digits.startswith("+"):
        digits = digits[1:]
    if len(digits) == 12 and digits.startswith("91"):
        digits = digits[2:]
    elif len(digits) == 11 and digits.startswith("0"):
        digits = digits[1:]
    return digits if _MOBILE_RE.match(digits) else None


class AccountService:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def find(self, identifier: str) -> MerchantAccount | None:
        """Look an account up by email (contains ``@``) or mobile number. Runs before any tenant is known."""
        ident = identifier.strip()
        async with system_context(self._session, reason="merchant account lookup"):
            if "@" in ident:
                return await self._session.scalar(select(MerchantAccount).where(MerchantAccount.email == normalise_email(ident)))
            mobile = normalise_mobile(ident)
            if mobile is None:
                return None
            return await self._session.scalar(select(MerchantAccount).where(MerchantAccount.mobile == mobile))

    async def create(self, *, email: str, mobile: str, password_hash: str, full_name: str, business_name: str, website: str | None) -> MerchantAccount:
        """Create the merchant and its account together. Raises :class:`Conflict` (``account_exists``) for a taken email or mobile."""
        exists = Conflict(code="account_exists", message="An account with this email or mobile number already exists.")
        async with system_context(self._session, reason="merchant signup"):
            taken = await self._session.scalar(
                select(MerchantAccount.id).where((MerchantAccount.email == email) | (MerchantAccount.mobile == mobile))
            )
            if taken is not None:
                raise exists
            account_id = uuid7()
            try:
                async with self._session.begin_nested():  # a concurrent signup for the same email/mobile loses cleanly
                    merchant = await MerchantService(self._session).get_or_create_by_ref(
                        "local", str(account_id), display_name=business_name, kyc_status="not_started"
                    )
                    account = MerchantAccount(
                        id=account_id, merchant_id=merchant.id, email=email, mobile=mobile, password_hash=password_hash,
                        full_name=full_name, business_name=business_name, website=website,
                    )
                    self._session.add(account)
                    await self._session.flush()
            except IntegrityError as exc:
                raise exists from exc
        return account

    async def mark_login(self, account: MerchantAccount) -> None:
        async with system_context(self._session, reason="merchant account login"):
            account.last_login_at = datetime.now(UTC)
            await self._session.flush()
